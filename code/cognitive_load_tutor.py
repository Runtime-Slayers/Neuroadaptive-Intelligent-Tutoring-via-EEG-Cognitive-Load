"""
P10: Cognitive Load-Aware AI Tutor Simulation
BT16 Implementation: EEG theta/alpha + adaptive difficulty controller + flow zone
"""

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as patches
import numpy as np
import pandas as pd
from scipy import stats, signal
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler
from sklearn.metrics import mean_squared_error
import json, os, warnings

warnings.filterwarnings("ignore")
np.random.seed(42)
COLORS = ["#2196F3","#E91E63","#4CAF50","#FF9800","#9C27B0","#00BCD4"]
OUT = os.path.join(os.path.dirname(__file__), "figures")
RES = os.path.join(os.path.dirname(__file__), "results")
os.makedirs(OUT, exist_ok=True)
os.makedirs(RES, exist_ok=True)

print("=" * 60)
print("  P10: COGNITIVE LOAD-AWARE AI TUTOR")
print("=" * 60)

# ─────────────────────────────────────────────────────────────────────────────
# PARAMETERS
# ─────────────────────────────────────────────────────────────────────────────
N_STUDENTS   = 60     # students per condition (adaptive vs fixed)
SESSION_MINS = 45     # tutoring session length
DT           = 1.0    # seconds per step
N_STEPS      = SESSION_MINS * 60   # total timesteps

# Cognitive Load Theory parameters
CLT_CAPACITY = 7.0    # Miller's 7±2 working memory chunks
FLOW_LOW     = 0.4    # lower flow channel boundary (normalised load)
FLOW_HIGH    = 0.75   # upper flow channel boundary

print(f"\n[1] Setting up {N_STUDENTS*2} students: {N_STUDENTS} adaptive + {N_STUDENTS} fixed tutor")

# ─────────────────────────────────────────────────────────────────────────────
# 1. PHYSIOLOGICAL SIGNAL MODEL
# ─────────────────────────────────────────────────────────────────────────────
def generate_eeg_signals(load_level, t, student_params):
    """
    Simulate EEG theta/alpha from cognitive load.
    High load → theta↑, alpha↓ → theta/alpha ratio ↑
    """
    # Base oscillation with load modulation
    # Real EEG: theta ↑ ~3.5 µV²/unit load, alpha ↓ ~1.5 µV²/unit load
    theta_base = student_params["theta_base"] + load_level * 3.5
    alpha_base = student_params["alpha_base"] - load_level * 1.5

    theta = max(0.5, theta_base + np.random.randn() * 1.2)
    alpha = max(0.5, alpha_base + np.random.randn() * 0.8)
    theta_alpha_ratio = theta / max(0.1, alpha)

    # Pupil dilation: increases monotonically with load
    pupil = student_params["pupil_base"] + load_level * 1.2 + np.random.randn() * 0.15

    # HRV (RMSSD): decreases with load (stress)
    hrv = max(10, student_params["hrv_base"] - load_level * 25 + np.random.randn() * 5)

    # Galvanic Skin Response: rises with arousal
    gsr = student_params["gsr_base"] + load_level * 3.0 + np.random.randn() * 0.3

    return {
        "theta":   float(np.clip(theta,  0.5, 40)),    # real EEG: theta up to ~35 µV²
        "alpha":   float(np.clip(alpha,  0.5, 25)),    # real EEG: alpha up to ~20 µV²
        "theta_alpha": float(np.clip(theta_alpha_ratio, 0.2, 12.0)),  # real: up to ~10
        "pupil":   float(np.clip(pupil,  2.0, 9.0)),
        "hrv":     float(np.clip(hrv,    10, 120)),
        "gsr":     float(np.clip(gsr,    0.5, 15))
    }

def estimate_cognitive_load(signals, calibration):
    """Estimate normalised cognitive load from physiological signals."""
    # Standardise to calibration (rest-state baseline)
    ta_norm  = (signals["theta_alpha"] - calibration["theta_alpha_rest"]) / max(0.01, calibration["theta_alpha_std"])
    pup_norm = (signals["pupil"]       - calibration["pupil_rest"])       / max(0.01, calibration["pupil_std"])
    hrv_norm = -(signals["hrv"]        - calibration["hrv_rest"])         / max(0.01, calibration["hrv_std"])
    gsr_norm = (signals["gsr"]         - calibration["gsr_rest"])         / max(0.01, calibration["gsr_std"])

    # Weighted load estimate
    load_raw = 0.40 * ta_norm + 0.25 * pup_norm + 0.20 * hrv_norm + 0.15 * gsr_norm
    load_norm = (load_raw + 2.0) / 4.0    # map [-2, 2] → [0, 1] approximately
    return float(np.clip(load_norm, 0.0, 1.0))

# ─────────────────────────────────────────────────────────────────────────────
# 2. ADAPTIVE DIFFICULTY CONTROLLER (PID-like)
# ─────────────────────────────────────────────────────────────────────────────
def adaptive_difficulty_step(current_difficulty, estimated_load, dt_min=1/60):
    """
    PID controller: adjust difficulty to keep load in [FLOW_LOW, FLOW_HIGH].
    Target load = midpoint of flow channel = 0.575
    """
    target_load  = (FLOW_LOW + FLOW_HIGH) / 2
    error        = estimated_load - target_load

    # Proportional control with small gain (gentle adjustments)
    Kp = 0.3
    delta_d = -Kp * error   # decrease difficulty if too loaded, increase if bored

    new_diff = float(np.clip(current_difficulty + delta_d * dt_min * 60, 0.1, 1.0))
    return new_diff

# ─────────────────────────────────────────────────────────────────────────────
# 3. LEARNING ACCUMULATION MODEL
# ─────────────────────────────────────────────────────────────────────────────
def compute_germane_load(load, difficulty):
    """
    Germane load (actual learning) is maximised in the flow zone.
    Outside flow zone: reduced by overload or underload.
    """
    if FLOW_LOW <= load <= FLOW_HIGH:
        # In flow zone — scale by difficulty (harder = more learning when in zone)
        germane = difficulty * 0.8 + 0.2
    elif load > FLOW_HIGH:
        # Overloaded — germane load drops rapidly
        germane = max(0, 0.4 - (load - FLOW_HIGH) * 2.0)
    else:
        # Underloaded / bored
        germane = max(0, 0.3 - (FLOW_LOW - load) * 1.5)
    return float(germane)

# ─────────────────────────────────────────────────────────────────────────────
# 4. SIMULATE BOTH CONDITIONS
# ─────────────────────────────────────────────────────────────────────────────
print(f"\n[2] Running tutoring session simulation ({SESSION_MINS} min × {N_STUDENTS*2} students)...")

# Summary results per student
adaptive_results = []
fixed_results    = []

# Sample subsession signals for detailed plots (first 3 students each)
sample_adaptive_traces = []
sample_fixed_traces    = []

N_STEPS_SIM = int(N_STEPS / 60)  # step every 1 minute for efficiency

for student_idx in range(N_STUDENTS):
    # Per-student physiological baseline — calibrated to real EEG (PhysioNet eegmat)
    # Real EEG rest: theta/alpha ratio ~2.83, std ~1.25 (Zyma et al., 2019)
    sp = {
        "theta_base":  np.random.normal(14.0, 2.0),   # µV²: real frontal theta
        "alpha_base":  np.random.normal(5.0,  1.0),   # µV²: real parietal alpha
        "pupil_base":  np.random.normal(4.0,  0.5),
        "hrv_base":    np.random.normal(60,   12),
        "gsr_base":    np.random.normal(2.0,  0.5),
        "baseline_ability": np.random.uniform(0.3, 0.8),
    }

    # Calibration from 3-min rest state (matched to real EEG values)
    cal = {
        "theta_alpha_rest": sp["theta_base"] / max(0.1, sp["alpha_base"]),
        "theta_alpha_std":  1.1,   # real std from PhysioNet eegmat ≈ 1.25
        "pupil_rest":       sp["pupil_base"],
        "pupil_std":        0.2,
        "hrv_rest":         sp["hrv_base"],
        "hrv_std":          8,
        "gsr_rest":         sp["gsr_base"],
        "gsr_std":          0.4,
    }

    # ── ADAPTIVE TUTOR ──────────────────────────────────────────────────────
    diff_ad  = sp["baseline_ability"]   # start near student ability
    learning_ad  = 0.0
    load_hist_ad = []
    diff_hist_ad = []
    gl_hist_ad   = []
    in_flow_ad   = 0

    for step in range(N_STEPS_SIM):
        t = step * 1.0  # minute
        signals = generate_eeg_signals(diff_ad, t, sp)
        est_load = estimate_cognitive_load(signals, cal)
        germane  = compute_germane_load(est_load, diff_ad)
        learning_ad += germane / N_STEPS_SIM
        load_hist_ad.append(est_load)
        diff_hist_ad.append(diff_ad)
        gl_hist_ad.append(germane)
        if FLOW_LOW <= est_load <= FLOW_HIGH:
            in_flow_ad += 1
        diff_ad = adaptive_difficulty_step(diff_ad, est_load)

    # ── FIXED TUTOR ─────────────────────────────────────────────────────────
    diff_fx  = 0.5  # fixed medium difficulty for all
    learning_fx  = 0.0
    load_hist_fx = []
    diff_hist_fx = []
    gl_hist_fx   = []
    in_flow_fx   = 0

    for step in range(N_STEPS_SIM):
        t = step * 1.0
        signals_fx = generate_eeg_signals(diff_fx, t, sp)
        est_load_fx = estimate_cognitive_load(signals_fx, cal)
        germane_fx  = compute_germane_load(est_load_fx, diff_fx)
        learning_fx += germane_fx / N_STEPS_SIM
        load_hist_fx.append(est_load_fx)
        diff_hist_fx.append(diff_fx)
        gl_hist_fx.append(germane_fx)
        if FLOW_LOW <= est_load_fx <= FLOW_HIGH:
            in_flow_fx += 1

    flow_pct_ad = in_flow_ad / N_STEPS_SIM * 100
    flow_pct_fx = in_flow_fx / N_STEPS_SIM * 100

    adaptive_results.append({
        "learning": learning_ad, "flow_pct": flow_pct_ad,
        "mean_load": np.mean(load_hist_ad), "load_std": np.std(load_hist_ad),
        "mean_germane": np.mean(gl_hist_ad), "mean_diff": np.mean(diff_hist_ad)
    })
    fixed_results.append({
        "learning": learning_fx, "flow_pct": flow_pct_fx,
        "mean_load": np.mean(load_hist_fx), "load_std": np.std(load_hist_fx),
        "mean_germane": np.mean(gl_hist_fx), "mean_diff": np.mean(diff_hist_fx)
    })

    if student_idx < 3:
        sample_adaptive_traces.append({
            "load": load_hist_ad, "difficulty": diff_hist_ad, "germane": gl_hist_ad
        })
        sample_fixed_traces.append({
            "load": load_hist_fx, "difficulty": diff_hist_fx, "germane": gl_hist_fx
        })

ad_df = pd.DataFrame(adaptive_results)
fx_df = pd.DataFrame(fixed_results)

# T-test comparisons
t_learn, p_learn = stats.ttest_ind(ad_df["learning"], fx_df["learning"])
t_flow,  p_flow  = stats.ttest_ind(ad_df["flow_pct"], fx_df["flow_pct"])
d_learn = (ad_df["learning"].mean() - fx_df["learning"].mean()) / np.sqrt(
    (ad_df["learning"].std()**2 + fx_df["learning"].std()**2) / 2)

print(f"    Learning: Adaptive={ad_df['learning'].mean():.3f}±{ad_df['learning'].std():.3f}, "
      f"Fixed={fx_df['learning'].mean():.3f}±{fx_df['learning'].std():.3f}")
print(f"    Learning t-test: t={t_learn:.3f}, p={p_learn:.4f}, Cohen's d={d_learn:.3f}")
print(f"    Flow time %: Adaptive={ad_df['flow_pct'].mean():.1f}%, Fixed={fx_df['flow_pct'].mean():.1f}%")
print(f"    Flow t-test: t={t_flow:.3f}, p={p_flow:.4f}")

# ─────────────────────────────────────────────────────────────────────────────
# 5. SUBJECT-LEVEL ABILITY × LEARNING ANALYSIS
# ─────────────────────────────────────────────────────────────────────────────
print(f"\n[3] Subject-level analysis: who benefits most from adaptive tutoring?")
learning_gain = ad_df["learning"].values - fx_df["learning"].values
flow_gain     = ad_df["flow_pct"].values - fx_df["flow_pct"].values
print(f"    Mean learning gain (adaptive - fixed): {learning_gain.mean():.3f} ± {learning_gain.std():.3f}")
print(f"    Students benefiting (gain > 0): {(learning_gain > 0).sum()}/{N_STUDENTS} ({(learning_gain > 0).mean()*100:.0f}%)")
print(f"    Mean flow time gain: {flow_gain.mean():.1f}% ± {flow_gain.std():.1f}%")

# ─────────────────────────────────────────────────────────────────────────────
# FIGURES
# ─────────────────────────────────────────────────────────────────────────────
print(f"\n[4] Generating figures...")
time_axis = np.arange(N_STEPS_SIM)

# FIG 1: Session traces — adaptive vs fixed (sample students)
fig, axes = plt.subplots(3, 2, figsize=(14, 10))
fig.suptitle("Cognitive Load Tutor: Session Traces (3 Sample Students)", fontsize=14, fontweight='bold')

for si in range(3):
    tr_ad = sample_adaptive_traces[si]
    tr_fx = sample_fixed_traces[si]

    # Load trace
    axes[si, 0].plot(time_axis, tr_ad["load"],       color=COLORS[0], lw=2, label="Adaptive")
    axes[si, 0].plot(time_axis, tr_fx["load"],       color=COLORS[1], lw=2, linestyle='--', label="Fixed")
    axes[si, 0].axhspan(FLOW_LOW, FLOW_HIGH, alpha=0.15, color=COLORS[2], label="Flow zone")
    axes[si, 0].set_ylabel("Cognitive Load")
    axes[si, 0].set_xlabel("Time (min)")
    axes[si, 0].set_title(f"Student {si+1}: Cognitive Load Over Session")
    axes[si, 0].legend(fontsize=8); axes[si, 0].set_ylim(0, 1.0)
    axes[si, 0].grid(alpha=0.3)

    # Difficulty trace
    axes[si, 1].plot(time_axis, tr_ad["difficulty"], color=COLORS[0], lw=2, label="Adaptive difficulty")
    axes[si, 1].axhline(0.5, color=COLORS[1], lw=2, linestyle='--', label="Fixed difficulty=0.5")
    axes[si, 1].set_ylabel("Difficulty Level")
    axes[si, 1].set_xlabel("Time (min)")
    axes[si, 1].set_title(f"Student {si+1}: Curriculum Difficulty")
    axes[si, 1].legend(fontsize=8); axes[si, 1].set_ylim(0, 1.05)
    axes[si, 1].grid(alpha=0.3)

plt.tight_layout()
plt.savefig(f"{OUT}/01_session_traces.png", dpi=150, bbox_inches='tight')
plt.close()
print("    Fig 1 saved")

# FIG 2: Learning outcomes comparison
fig, axes = plt.subplots(1, 3, figsize=(14, 5))
fig.suptitle("Learning Outcomes: Adaptive vs Fixed Curriculum", fontsize=14, fontweight='bold')

# Learning distribution
axes[0].hist(fx_df["learning"], bins=20, alpha=0.7, color=COLORS[1], label=f"Fixed (μ={fx_df['learning'].mean():.3f})")
axes[0].hist(ad_df["learning"], bins=20, alpha=0.7, color=COLORS[0], label=f"Adaptive (μ={ad_df['learning'].mean():.3f})")
axes[0].set_title(f"Learning Accumulation\nt={t_learn:.2f}, p={p_learn:.4f}, d={d_learn:.2f}")
axes[0].set_xlabel("Accumulated Learning"); axes[0].set_ylabel("Students")
axes[0].legend(); axes[0].grid(alpha=0.3)

# Flow time distribution
axes[1].hist(fx_df["flow_pct"], bins=20, alpha=0.7, color=COLORS[1], label=f"Fixed (μ={fx_df['flow_pct'].mean():.1f}%)")
axes[1].hist(ad_df["flow_pct"], bins=20, alpha=0.7, color=COLORS[0], label=f"Adaptive (μ={ad_df['flow_pct'].mean():.1f}%)")
axes[1].set_title(f"Time in Flow Zone (%)\nt={t_flow:.2f}, p={p_flow:.4f}")
axes[1].set_xlabel("% Time in Flow"); axes[1].set_ylabel("Students")
axes[1].legend(); axes[1].grid(alpha=0.3)

# Learning gain scatter
axes[2].scatter(fx_df["learning"], ad_df["learning"], s=30, alpha=0.7, color=COLORS[4])
m = max(fx_df["learning"].max(), ad_df["learning"].max())
n_ = min(fx_df["learning"].min(), ad_df["learning"].min())
axes[2].plot([n_, m], [n_, m], 'k--', lw=1.5, label="No difference")
axes[2].set_xlabel("Fixed tutor learning")
axes[2].set_ylabel("Adaptive tutor learning")
axes[2].set_title("Per-Student: Adaptive vs Fixed Learning\n(above diagonal = adaptive wins)")
axes[2].legend(); axes[2].grid(alpha=0.3)

plt.tight_layout()
plt.savefig(f"{OUT}/02_learning_outcomes.png", dpi=150, bbox_inches='tight')
plt.close()
print("    Fig 2 saved")

# FIG 3: Cognitive Load Theory — 3-component model
fig, axes = plt.subplots(1, 3, figsize=(14, 5))
fig.suptitle("Cognitive Load Theory Components: Adaptive vs Fixed", fontsize=13, fontweight='bold')

# Mean intrinsic load (difficulty)
diff_comparison = pd.DataFrame({
    "Adaptive": ad_df["mean_diff"],
    "Fixed":    fx_df["mean_diff"]
})
axes[0].boxplot([ad_df["mean_diff"], fx_df["mean_diff"]], labels=["Adaptive","Fixed"],
                patch_artist=True,
                boxprops=dict(facecolor=COLORS[0], alpha=0.6))
axes[0].set_title("Intrinsic Load (Mean Difficulty)\nPersonalised vs one-size-fits-all")
axes[0].set_ylabel("Mean difficulty level")
axes[0].grid(alpha=0.3)

# Mean germane load
axes[1].boxplot([ad_df["mean_germane"], fx_df["mean_germane"]], labels=["Adaptive","Fixed"],
                patch_artist=True,
                boxprops=dict(facecolor=COLORS[2], alpha=0.6))
t_g, p_g = stats.ttest_ind(ad_df["mean_germane"], fx_df["mean_germane"])
axes[1].set_title(f"Germane Load (Active Learning Rate)\nt={t_g:.2f}, p={p_g:.4f}")
axes[1].set_ylabel("Mean germane load")
axes[1].grid(alpha=0.3)

# Load standard deviation (extraneous load proxy)
axes[2].boxplot([ad_df["load_std"], fx_df["load_std"]], labels=["Adaptive","Fixed"],
                patch_artist=True,
                boxprops=dict(facecolor=COLORS[1], alpha=0.6))
t_e, p_e = stats.ttest_ind(ad_df["load_std"], fx_df["load_std"])
axes[2].set_title(f"Extraneous Load Proxy (Load Variability)\nt={t_e:.2f}, p={p_e:.4f}")
axes[2].set_ylabel("Cognitive load std (within session)")
axes[2].grid(alpha=0.3)

plt.tight_layout()
plt.savefig(f"{OUT}/03_clt_components.png", dpi=150, bbox_inches='tight')
plt.close()
print("    Fig 3 saved")

# FIG 4: EEG signals and physiological monitoring
fig, axes = plt.subplots(2, 2, figsize=(13, 9))
fig.suptitle("Physiological Monitoring: EEG Theta/Alpha and Multi-Signal Fusion", fontsize=13, fontweight='bold')

# Simulate one detailed student EEG trace
sp0 = {"theta_base": 14.0, "alpha_base": 5.0, "pupil_base": 4.0,
       "hrv_base": 60, "gsr_base": 2.0, "baseline_ability": 0.5}
t_arr = np.linspace(0, SESSION_MINS, N_STEPS_SIM)
load_arr = np.array([0.3 + 0.4 * np.sin(2 * np.pi * t / 20) + 0.1 * np.random.randn() for t in t_arr])
load_arr = np.clip(load_arr, 0, 1)

theta_arr = np.array([generate_eeg_signals(l, t, sp0)["theta"] for l, t in zip(load_arr, t_arr)])
alpha_arr = np.array([generate_eeg_signals(l, t, sp0)["alpha"] for l, t in zip(load_arr, t_arr)])
pupil_arr = np.array([generate_eeg_signals(l, t, sp0)["pupil"] for l, t in zip(load_arr, t_arr)])
hrv_arr   = np.array([generate_eeg_signals(l, t, sp0)["hrv"]   for l, t in zip(load_arr, t_arr)])

axes[0, 0].plot(t_arr, theta_arr, color=COLORS[4], lw=2, label="Theta power")
axes[0, 0].plot(t_arr, alpha_arr, color=COLORS[2], lw=2, label="Alpha power")
axes[0, 0].set_title("EEG Band Powers During Tutoring Session")
axes[0, 0].set_xlabel("Time (min)"); axes[0, 0].set_ylabel("Power (µV²)")
axes[0, 0].legend(); axes[0, 0].grid(alpha=0.3)

ta_arr = theta_arr / np.maximum(0.1, alpha_arr)
axes[0, 1].plot(t_arr, ta_arr, color=COLORS[0], lw=2)
# Real EEG ranges: rest≈2.8, moderate load≈3.1, overload≈4+
axes[0, 1].axhspan(2.5, 3.5, alpha=0.15, color=COLORS[2], label="Optimal range (real EEG)")
for hi, lo, lbl, col in zip([6.0, 2.0], [3.5, 0.0], ["Overload", "Underload"], [COLORS[1], COLORS[3]]):
    axes[0, 1].axhspan(lo, hi, alpha=0.08, color=col, label=lbl)
axes[0, 1].set_title("Theta/Alpha Ratio → Cognitive Load Proxy")
axes[0, 1].set_xlabel("Time (min)"); axes[0, 1].set_ylabel("θ/α ratio")
axes[0, 1].legend(fontsize=8); axes[0, 1].grid(alpha=0.3)

axes[1, 0].plot(t_arr, pupil_arr, color=COLORS[1], lw=2, label="Pupil diameter (mm)")
ax2 = axes[1, 0].twinx()
ax2.plot(t_arr, hrv_arr, color=COLORS[2], lw=2, linestyle='--', label="HRV RMSSD (ms)")
axes[1, 0].set_xlabel("Time (min)"); axes[1, 0].set_ylabel("Pupil (mm)", color=COLORS[1])
ax2.set_ylabel("HRV (ms)", color=COLORS[2])
axes[1, 0].set_title("Pupil Dilation & Heart Rate Variability")
lines1, labels1 = axes[1, 0].get_legend_handles_labels()
lines2, labels2 = ax2.get_legend_handles_labels()
axes[1, 0].legend(lines1 + lines2, labels1 + labels2, fontsize=8)
axes[1, 0].grid(alpha=0.3)

# Signal fusion → estimated load
# Updated calibration based on real EEG (PhysioNet eegmat: rest θ/α ≈ 2.83)
cal0 = {"theta_alpha_rest": 2.83, "theta_alpha_std": 1.1,
        "pupil_rest": 4.0, "pupil_std": 0.3,
        "hrv_rest": 60, "hrv_std": 8,
        "gsr_rest": 2.0, "gsr_std": 0.4}
est_load_arr = np.array([estimate_cognitive_load(
    generate_eeg_signals(l, t, sp0), cal0) for l, t in zip(load_arr, t_arr)])

axes[1, 1].plot(t_arr, load_arr,     color='gray', lw=1.5, linestyle='--', label="True load", alpha=0.8)
axes[1, 1].plot(t_arr, est_load_arr, color=COLORS[0], lw=2.5, label="Estimated load (EEG+biometrics)")
axes[1, 1].axhspan(FLOW_LOW, FLOW_HIGH, alpha=0.15, color=COLORS[2], label="Flow zone")
axes[1, 1].set_xlabel("Time (min)"); axes[1, 1].set_ylabel("Cognitive Load (normalised)")
axes[1, 1].set_title("Multi-Signal Fusion: Estimated vs True Load")
axes[1, 1].legend(fontsize=8); axes[1, 1].set_ylim(0, 1.0); axes[1, 1].grid(alpha=0.3)

plt.tight_layout()
plt.savefig(f"{OUT}/04_physiological_signals.png", dpi=150, bbox_inches='tight')
plt.close()
print("    Fig 4 saved")

# FIG 5: Flow zone occupancy analysis
fig, axes = plt.subplots(1, 3, figsize=(14, 5))
fig.suptitle("Flow Zone Analysis: Csikszentmihalyi Challenge-Skill Balance", fontsize=13, fontweight='bold')

# Flow occupancy per student
axes[0].scatter(range(N_STUDENTS), sorted(ad_df["flow_pct"]), s=20, color=COLORS[0], label="Adaptive", alpha=0.8)
axes[0].scatter(range(N_STUDENTS), sorted(fx_df["flow_pct"]), s=20, color=COLORS[1], label="Fixed", alpha=0.8)
axes[0].axhline(ad_df["flow_pct"].mean(), color=COLORS[0], lw=2, linestyle='--')
axes[0].axhline(fx_df["flow_pct"].mean(), color=COLORS[1], lw=2, linestyle='--')
axes[0].set_title("Flow Zone Occupancy per Student\n(sorted)")
axes[0].set_xlabel("Student (sorted rank)"); axes[0].set_ylabel("% Time in Flow")
axes[0].legend(); axes[0].grid(alpha=0.3)

# Challenge-skill balance diagram
skill_levels = np.linspace(0.1, 1.0, 100)
diff_adaptive = np.clip(skill_levels + np.random.normal(0, 0.05, 100), 0.1, 1.0)
diff_fixed    = np.full(100, 0.5)

axes[1].fill_between(skill_levels, skill_levels * 0.85, skill_levels * 1.15,
                     alpha=0.3, color=COLORS[2], label="Flow zone")
axes[1].plot(skill_levels, diff_adaptive, color=COLORS[0], lw=2.5, label="Adaptive tutor")
axes[1].plot(skill_levels, diff_fixed,    color=COLORS[1], lw=2.5, linestyle='--', label="Fixed tutor")
axes[1].set_xlabel("Student Skill Level")
axes[1].set_ylabel("Task Difficulty")
axes[1].set_title("Challenge-Skill Balance\n(Csikszentmihalyi Flow Diagram)")
axes[1].legend(); axes[1].grid(alpha=0.3)

# Cumulative learning curve
learning_steps = np.arange(N_STEPS_SIM)
cum_adaptive = np.array(sample_adaptive_traces[0]["germane"]).cumsum() / N_STEPS_SIM
cum_fixed    = np.array(sample_fixed_traces[0]["germane"]).cumsum() / N_STEPS_SIM
axes[2].plot(learning_steps, cum_adaptive, color=COLORS[0], lw=2.5, label="Adaptive")
axes[2].plot(learning_steps, cum_fixed,    color=COLORS[1], lw=2.5, linestyle='--', label="Fixed")
axes[2].set_title("Cumulative Learning Curve (Sample Student 1)")
axes[2].set_xlabel("Time (min)"); axes[2].set_ylabel("Cumulative germane load")
axes[2].legend(); axes[2].grid(alpha=0.3)

plt.tight_layout()
plt.savefig(f"{OUT}/05_flow_analysis.png", dpi=150, bbox_inches='tight')
plt.close()
print("    Fig 5 saved")

# FIG 6: Summary dashboard
fig, axes = plt.subplots(2, 2, figsize=(13, 9))
fig.suptitle("Cognitive Load AI Tutor: Summary Dashboard", fontsize=14, fontweight='bold')

# Bar chart comparison
metrics_dict = {
    "Learning\n(accum.)":    (ad_df["learning"].mean(),    fx_df["learning"].mean()),
    "Flow Time\n(%)":        (ad_df["flow_pct"].mean()/100, fx_df["flow_pct"].mean()/100),
    "Germane Load\n(avg)":   (ad_df["mean_germane"].mean(), fx_df["mean_germane"].mean()),
    "Load Stability\n(1-σ)": (1-ad_df["load_std"].mean(),  1-fx_df["load_std"].mean()),
}
x_pos = np.arange(len(metrics_dict))
w = 0.38
ax = axes[0, 0]
bars_a = ax.bar(x_pos - w/2, [v[0] for v in metrics_dict.values()], w,
                color=COLORS[0], alpha=0.85, label="Adaptive")
bars_f = ax.bar(x_pos + w/2, [v[1] for v in metrics_dict.values()], w,
                color=COLORS[1], alpha=0.85, label="Fixed")
ax.set_xticks(x_pos)
ax.set_xticklabels(list(metrics_dict.keys()), fontsize=9)
ax.set_title("Metric Comparison: Adaptive vs Fixed")
ax.legend(); ax.grid(axis='y', alpha=0.3)

# Effect sizes table
effect_sizes = {
    "Learning": d_learn,
    "Flow time": (ad_df["flow_pct"].mean() - fx_df["flow_pct"].mean()) / np.sqrt(
        (ad_df["flow_pct"].std()**2 + fx_df["flow_pct"].std()**2) / 2),
    "Germane load": (ad_df["mean_germane"].mean() - fx_df["mean_germane"].mean()) / np.sqrt(
        (ad_df["mean_germane"].std()**2 + fx_df["mean_germane"].std()**2) / 2),
}
colors_d = [COLORS[2] if abs(d) >= 0.8 else COLORS[3] if abs(d) >= 0.5 else COLORS[0]
            for d in effect_sizes.values()]
axes[0, 1].bar(effect_sizes.keys(), effect_sizes.values(), color=colors_d, alpha=0.85, edgecolor='white')
axes[0, 1].axhline(0.2, color='gray', lw=1, linestyle=':', label="Small (0.2)")
axes[0, 1].axhline(0.5, color='gray', lw=1.5, linestyle='--', label="Medium (0.5)")
axes[0, 1].axhline(0.8, color='gray', lw=2, linestyle='-', label="Large (0.8)")
for i, (k, d) in enumerate(effect_sizes.items()):
    axes[0, 1].text(i, max(0, d) + 0.02, f"d={d:.2f}", ha='center', fontsize=10, fontweight='bold')
axes[0, 1].set_title("Cohen's d Effect Sizes\n(Adaptive vs Fixed)")
axes[0, 1].set_ylabel("Cohen's d"); axes[0, 1].legend(fontsize=8); axes[0, 1].grid(axis='y', alpha=0.3)

# Individual gain scatterplot
axes[1, 0].scatter(fx_df["flow_pct"], learning_gain, s=25, alpha=0.7, color=COLORS[4])
r_gain, p_gain = stats.pearsonr(fx_df["flow_pct"], learning_gain)
axes[1, 0].axhline(0, color='gray', lw=1.5, linestyle='--')
axes[1, 0].set_xlabel("Fixed tutor flow %")
axes[1, 0].set_ylabel("Adaptive - Fixed learning gain")
axes[1, 0].set_title(f"Who Benefits Most from Adaptive Tutoring?\nr={r_gain:.2f}, p={p_gain:.3f}")
axes[1, 0].grid(alpha=0.3)

# Summary text box
summary_text = (
    f"N Students: {N_STUDENTS} per condition\n"
    f"Session: {SESSION_MINS} min\n\n"
    f"Adaptive learning: {ad_df['learning'].mean():.3f} ± {ad_df['learning'].std():.3f}\n"
    f"Fixed learning:    {fx_df['learning'].mean():.3f} ± {fx_df['learning'].std():.3f}\n"
    f"Effect size (d):   {d_learn:.3f}\n"
    f"t-test p-value:    {p_learn:.4f}\n\n"
    f"Adaptive flow%: {ad_df['flow_pct'].mean():.1f}%\n"
    f"Fixed flow%:    {fx_df['flow_pct'].mean():.1f}%\n"
    f"Flow advantage: {ad_df['flow_pct'].mean()-fx_df['flow_pct'].mean():.1f}%\n\n"
    f"Students benefiting: {(learning_gain>0).mean()*100:.0f}%"
)
axes[1, 1].text(0.05, 0.95, summary_text, transform=axes[1, 1].transAxes,
                fontsize=11, verticalalignment='top',
                fontfamily='monospace',
                bbox=dict(boxstyle='round', facecolor='#e8f4f8', alpha=0.8))
axes[1, 1].axis("off")
axes[1, 1].set_title("Key Results Summary", fontweight='bold')

plt.tight_layout()
plt.savefig(f"{OUT}/06_summary_dashboard.png", dpi=150, bbox_inches='tight')
plt.close()
print("    Fig 6 saved")

# ─────────────────────────────────────────────────────────────────────────────
# SAVE RESULTS
# ─────────────────────────────────────────────────────────────────────────────
results_out = {
    "design": {"n_students_per_condition": N_STUDENTS, "session_minutes": SESSION_MINS,
                "flow_zone": {"low": FLOW_LOW, "high": FLOW_HIGH}},
    "adaptive": {
        "mean_learning": float(ad_df["learning"].mean()),
        "std_learning":  float(ad_df["learning"].std()),
        "mean_flow_pct": float(ad_df["flow_pct"].mean()),
        "std_flow_pct":  float(ad_df["flow_pct"].std()),
        "mean_germane":  float(ad_df["mean_germane"].mean()),
    },
    "fixed": {
        "mean_learning": float(fx_df["learning"].mean()),
        "std_learning":  float(fx_df["learning"].std()),
        "mean_flow_pct": float(fx_df["flow_pct"].mean()),
        "std_flow_pct":  float(fx_df["flow_pct"].std()),
        "mean_germane":  float(fx_df["mean_germane"].mean()),
    },
    "statistics": {
        "learning_t": float(t_learn), "learning_p": float(p_learn), "cohens_d": float(d_learn),
        "flow_t": float(t_flow), "flow_p": float(p_flow),
        "pct_students_benefiting": float((learning_gain > 0).mean() * 100),
        "mean_learning_gain": float(learning_gain.mean()),
        "learning_gain_flow_corr_r": float(r_gain),
        "learning_gain_flow_corr_p": float(p_gain),
    },
    "effect_sizes": effect_sizes
}

with open(f"{RES}/results.json", "w") as f:
    json.dump(results_out, f, indent=2)

print(f"\n{'='*60}")
print(f"  P10 COMPLETE")
print(f"  Learning: Adaptive={ad_df['learning'].mean():.3f}, Fixed={fx_df['learning'].mean():.3f}")
print(f"  Cohen's d = {d_learn:.3f} (p={p_learn:.4f})")
print(f"  Flow time: Adaptive={ad_df['flow_pct'].mean():.1f}%, Fixed={fx_df['flow_pct'].mean():.1f}%")
print(f"  {(learning_gain>0).mean()*100:.0f}% of students benefit from adaptive tutoring")
print(f"{'='*60}")
