# SmolVLA Real-Time Inference & Edge Telemetry Validation

Empirical systems validation, asynchronous scheduling benchmark, and telemetry observability harness for **SmolVLA: A Vision-Language-Action Model for Affordable and Efficient Robotics** (Shukor et al., 2025 — [`arXiv:2506.01844`](https://arxiv.org/abs/2506.01844)), executed on consumer **4 GB VRAM** edge GPU hardware.

---

## Key Engineering Highlights
- **4 GB Edge VRAM Compliance:** Verified that `lerobot/smolvla_base` (450M parameters: 16-layer SmolVLM2 backbone + 100M Flow-Matching Action Expert) runs at **1,796.8 MB peak VRAM (43.9% of 4,096 MB)** on an NVIDIA GeForce GTX 1650.
- **Asynchronous Action Chunking (Algorithm 1):** Implemented a decoupled `PolicyServer` background GPU worker and `RobotClient` real-time 20 Hz actuation queue with proactive watermark triggering ($g = 0.7$, triggering refill at $\le 35$ remaining actions), reducing control-step **p99 tail latency by 58.7%** (`2900.81 ms` $\rightarrow$ `1198.85 ms`).
- **Flow-Matching Step Scaling ($K=10 \rightarrow K=2$):** Reduced Euler ODE integration steps from 10 to 2 under asynchronous scheduling, cutting p99 control-step latency to **958.33 ms** and total wall-clock execution time by **2.48×** (`5.802 s` $\rightarrow$ `2.338 s`).
- **Hardware-Aware Precision Profiling (Turing TU117):** Demonstrated that because the GTX 1650 lacks Tensor Cores, native **FP32 (`903.2 ms` p50)** outperforms **AMP-FP16 (`2901.1 ms` p50)** by **3.21×**, fitting comfortably inside the **1,750 ms** zero-stall buffer runway ($35 \times 50\text{ ms}$) at 20 Hz.

---

## System Architecture

```text
+-----------------------------------------------+         +-----------------------------------------------+
|  RobotClient (Deterministic 20 Hz / 50 ms)    |         |  PolicyServer (Async GPU Worker | GTX 1650)   |
|                                               |         |                                               |
|  [Sensors: 256x256 RGB + 6-DoF Joint State]   |         |  [SmolVLM2-500M Backbone (16 Layers)]         |
|                     |                         |         |   PixelShuffle Compression (64 tokens/frame)  |
|                     v                         |         |                     |                         |
|  [FIFO Action Queue (Horizon n = 50)] --------+-------->|                     v                         |
|   Trigger GPU refill when |Q_t| <= 35 (g=0.7) |         |  [Flow-Matching Action Expert (100M)]         |
|                     |                         |<--------+   K-Step Euler ODE (K=10 or K=2) -> 50x6 Chunk|
|                     v                         |         |                                               |
|  [6-DoF Actuator Execution (<0.01 ms/pop)]    |         |  [Span Telemetry Emitter -> JSON / PNG]       |
+-----------------------------------------------+         +-----------------------------------------------+

Quickstart & Reproduction
Create and activate a virtual environment (uv):

uv venv --python 3.12
.\.venv\Scripts\Activate.ps1
Install CUDA PyTorch and LeRobot (smolvla):

uv pip install torch torchvision --index-url [https://download.pytorch.org/whl/cu126](https://download.pytorch.org/whl/cu126)
uv pip install "lerobot[smolvla]" matplotlib numpy psutil python-pptx
Run the validation harness & regenerate slides:

python run_smolvla_validation.py
python generate_smolvla_presentation.py


Repository Structure
├── run_smolvla_validation.py          # PyTorch/CUDA benchmark & async queue telemetry harness
├── generate_smolvla_presentation.py   # Automated 8-slide widescreen PPTX generator
├── SmolVLA_Technical_Presentation.pptx# Executive technical slide deck with embedded charts
├── smolvla_technical_report.pdf       # Full 7-section technical report (math, control, results)
└── smolvla_telemetry_results/
    ├── smolvla_telemetry_report.json  # Hardware specs + p50/p95/p99 latency & VRAM telemetry
    ├── trace_spans.json               # OpenTelemetry-style execution span traces
    └── smolvla_validation_chart.png   # Side-by-side p99 tail latency & peak VRAM chart


