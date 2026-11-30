"""
SmolVLA (arXiv:2506.01844) Real-Time Inference & Observability Validation Harness
Hardware Target: Windows | AMD Ryzen 5 4600H | 24 GB RAM | NVIDIA GTX 1650 (4 GB VRAM)

Implements & Validates:
1. Synchronous Blocking Inference (FP32 & AMP-FP16) vs. Decoupled Asynchronous Action-Chunking (Alg. 1)
2. Flow-Matching Denoising Step Scaling (K=10 vs. K=2 Euler steps)
3. Systems Observability: p50/p95/p99 latency, peak VRAM (MB), deadline miss %, and JSON trace spans
"""

# --- Standard Library Imports ---
import os                                          # Provides functions for creating directories and joining file paths
import time                                        # Provides high-resolution monotonic timers (time.perf_counter)
import json                                        # Serializes benchmark metrics and execution spans into JSON files
import threading                                   # Enables concurrent PolicyServer background worker and synchronization locks
from dataclasses import dataclass, asdict          # Simplifies structured configuration/metrics classes and dict conversion
from typing import Dict, List, Any                 # Adds static type hints for clarity and IDE autocompletion

# --- Third-Party Scientific & ML Imports ---
import numpy as np                                 # Computes latency percentiles (p50, p95, p99) and array operations
import torch                                       # PyTorch deep learning engine and CUDA GPU memory/kernel management
import matplotlib.pyplot as plt                    # Generates side-by-side validation bar charts saved as PNG


@dataclass
class BenchmarkConfig:
    """Centralized configuration parameters matching Shukor et al. (2025)."""
    model_id: str = "lerobot/smolvla_base"         # Hugging Face checkpoint ID for the pretrained 450M SmolVLA model
    control_freq_hz: float = 20.0                  # Target robot actuation loop frequency (20 Hz = 50.0 ms per tick)
    chunk_size: int = 50                           # Action horizon n = 50 future actions predicted per forward pass
    async_trigger_threshold: float = 0.7           # Queue watermark g = 0.7 (triggers async refill when <= 35 actions left)
    warmup_runs: int = 2                           # Untimed GPU forward passes to initialize CUDA/cuDNN kernels
    episode_control_steps: int = 60                # Total simulated robot control ticks (60 steps @ 20 Hz = 3.0 seconds)
    output_dir: str = "smolvla_telemetry_results"  # Folder where JSON reports, trace spans, and PNG charts are written


@dataclass
class RunMetrics:
    """Stores hardware, latency, and real-time SLO metrics for one benchmark configuration."""
    config_label: str                              # Display name for this run (e.g., "1. Sync FP32 (K=10)")
    precision: str                                 # Precision mode used ("float32" or "amp_fp16")
    flow_steps: int                                # Number of Euler denoising steps K in the Flow-Matching Action Expert
    execution_mode: str                            # Execution architecture ("Synchronous" or "Asynchronous")
    peak_vram_mb: float                            # Maximum GPU VRAM allocated during the run (in Megabytes)
    infer_p50_ms: float                            # Median (50th percentile) raw neural network forward pass time (ms)
    infer_p95_ms: float                            # 95th percentile raw neural network forward pass time (ms)
    infer_p99_ms: float                            # 99th percentile raw neural network forward pass time (ms)
    step_p50_ms: float                             # Median latency experienced per robot control-loop tick (ms)
    step_p99_ms: float                             # 99th percentile tail latency per robot control-loop tick (ms)
    slo_budget_ms: float                           # Real-time deadline budget per control tick (50.0 ms at 20 Hz)
    deadline_miss_pct: float                       # Percentage of control ticks that exceeded the 50.0 ms deadline
    total_wall_sec: float                          # Total wall-clock elapsed time to complete all 60 control ticks (s)
    effective_hz: float                            # Effective average control frequency achieved (steps / total_wall_sec)
    speedup_vs_baseline: float = 1.0               # Wall-clock speedup multiplier compared to Run 1 (Sync FP32)


def inspect_hardware() -> Dict[str, Any]:
    """Queries CUDA GPU properties and returns a hardware metadata dictionary."""
    if torch.cuda.is_available():                  # Check if PyTorch detects an active NVIDIA CUDA GPU
        props = torch.cuda.get_device_properties(0)  # Fetch hardware specs for GPU 0 (NVIDIA GeForce GTX 1650)
        return {
            "device": "cuda",                      # Target compute backend ("cuda")
            "gpu_name": props.name,                # GPU model string
            "vram_total_mb": round(props.total_memory / (1024 ** 2), 1),  # Convert total VRAM bytes to MB
            "cuda_version": torch.version.cuda,    # Active CUDA runtime version
            "pytorch_version": torch.__version__,  # Installed PyTorch version
        }
    return {"device": "cpu", "gpu_name": "CPU", "vram_total_mb": 0.0}  # Fallback metadata if running without GPU


def load_policy_and_processors(model_id: str, dtype: torch.dtype, device: str):
    """Downloads and loads SmolVLAPolicy onto the GPU in evaluation mode."""
    try:
        # Import path for current LeRobot releases (>= 0.4.4 / 0.7.0)
        from lerobot.policies.smolvla import SmolVLAPolicy
        from lerobot.policies.factory import make_pre_post_processors
    except ImportError:
        # Backward-compatible import path for older LeRobot versions
        from lerobot.common.policies.smolvla.modeling_smolvla import SmolVLAPolicy
        make_pre_post_processors = None

    print(f"[LOAD] Loading '{model_id}' ({dtype}) onto {device}...")
    policy = SmolVLAPolicy.from_pretrained(model_id)  # Load pretrained 450M SmolVLA weights from local cache / HF Hub
    policy.eval()                                     # Disable dropout and training-only layers for inference
    policy.to(device=device, dtype=dtype)             # Transfer model parameters onto the GTX 1650 GPU

    preprocessor, postprocessor = None, None          # Initialize optional processor placeholders
    if make_pre_post_processors is not None:
        try:
            # Build official LeRobot input/output normalizers configured for the target device
            preprocessor, postprocessor = make_pre_post_processors(
                policy.config,
                pretrained_path=model_id,
                preprocessor_overrides={"device_processor": {"device": device}},
            )
        except Exception as e:
            print(f"[WARN] Using direct tensor inputs (processor fallback: {e})")  # Graceful fallback if offline

    return policy, preprocessor, postprocessor        # Return loaded policy and processors


def create_synthetic_observation(policy, dtype: torch.dtype, device: str) -> Dict[str, torch.Tensor]:
    """Generates dummy multi-modal observation tensors (RGB image, 6-DoF joint state, and language prompt)."""
    obs: Dict[str, Any] = {}                          # Dictionary holding named input tensors expected by SmolVLA
    # Inspect model config to match exact camera/state keys and tensor shapes
    input_features = getattr(policy.config, "input_features", {}) or {}

    for key, feat in input_features.items():
        shape = tuple(feat.shape)                     # Read expected tensor shape (e.g., (3, 256, 256) or (6,))
        if "image" in key:
            obs[key] = torch.rand((1, *shape), device=device, dtype=dtype)   # Create batch=1 random RGB tensor
        else:
            obs[key] = torch.zeros((1, *shape), device=device, dtype=dtype)  # Create batch=1 zeroed joint state tensor

    if not obs:
        # Fallback input tensors if model config does not expose input_features
        obs["observation.images.camera1"] = torch.rand((1, 3, 256, 256), device=device, dtype=dtype)
        obs["observation.state"] = torch.zeros((1, 6), device=device, dtype=dtype)

    # Create dummy tokenized task instruction (16 tokens) and attention mask for the SmolVLM2 backbone
    obs["observation.language.tokens"] = torch.ones((1, 16), dtype=torch.long, device=device)
    obs["observation.language.attention_mask"] = torch.ones((1, 16), dtype=torch.bool, device=device)
    return obs                                        # Return complete multi-modal observation dictionary


@torch.inference_mode()  # Disables PyTorch autograd tracking to reduce memory footprint and boost speed
def infer_action_chunk(policy, obs: Dict[str, torch.Tensor], flow_steps: int, chunk_size: int, device: str, use_amp_fp16: bool = False):
    """Executes one VLM + Flow-Matching Action Expert pass and returns (action_chunk, latency_ms)."""
    if hasattr(policy.config, "num_steps"):
        policy.config.num_steps = flow_steps          # Set number of Euler denoising steps (K=10 or K=2)

    if device == "cuda":
        torch.cuda.synchronize()                      # Flush pending GPU operations before starting the timer
    t_start = time.perf_counter()                     # Capture high-precision start timestamp

    # Configure Automatic Mixed Precision (AMP): runs ops in FP16 while avoiding Float-vs-Half noise tensor errors
    amp_ctx = (
        torch.amp.autocast(device_type="cuda", dtype=torch.float16)
        if (device == "cuda" and use_amp_fp16)
        else torch.amp.autocast(device_type=device, enabled=False)
    )

    with amp_ctx:                                     # Enter FP16 autocast or standard FP32 execution context
        if hasattr(policy, "predict_action_chunk"):
            # Predict all n=50 future actions in a single forward pass
            chunk_tensor = policy.predict_action_chunk(obs)
            chunk_np = chunk_tensor[0].detach().float().cpu().numpy()  # Move output chunk from GPU to CPU NumPy
        else:
            # Fallback loop if predict_action_chunk is not exposed by policy class
            policy.reset()
            actions = []
            for _ in range(chunk_size):
                act = policy.select_action(obs)
                actions.append(act[0].detach().float().cpu().numpy())
            chunk_np = np.stack(actions, axis=0)

    if device == "cuda":
        torch.cuda.synchronize()                      # Wait until all CUDA kernels finish before stopping timer
    elapsed_ms = (time.perf_counter() - t_start) * 1000.0  # Calculate exact GPU inference latency in milliseconds
    return chunk_np, elapsed_ms                       # Return predicted (50, 6) action chunk and latency


def run_synchronous_benchmark(policy, cfg: BenchmarkConfig, dtype: torch.dtype, flow_steps: int, device: str, label: str, traces: list, use_amp_fp16: bool = False) -> RunMetrics:
    """Baseline: Synchronous blocking loop where the robot stalls whenever its action buffer runs empty."""
    if device == "cuda":
        torch.cuda.empty_cache()                      # Release unused cached VRAM blocks
        torch.cuda.reset_peak_memory_stats()          # Reset CUDA peak memory tracker for this benchmark run

    obs = create_synthetic_observation(policy, dtype, device)  # Pre-allocate synthetic observation inputs
    slo_ms = 1000.0 / cfg.control_freq_hz            # Real-time deadline per control step (50.0 ms at 20 Hz)

    # Run untimed warmup passes so initial CUDA kernel compilation doesn't distort latency measurements
    for _ in range(cfg.warmup_runs):
        infer_action_chunk(policy, obs, flow_steps, cfg.chunk_size, device, use_amp_fp16=use_amp_fp16)

    infer_times: List[float] = []                     # Records latency of each GPU model inference call
    step_times: List[float] = []                      # Records latency of each individual robot control tick
    buffer: List[np.ndarray] = []                     # Local FIFO action buffer storing remaining chunk steps

    t_ep_start = time.perf_counter()                  # Start overall episode wall-clock timer
    for step_idx in range(cfg.episode_control_steps):
        t_step = time.perf_counter()                  # Start timer for the current control tick

        # Synchronous bottleneck: when the buffer empties, the robot halts and waits for a full VLM forward pass
        if len(buffer) == 0:
            chunk, inf_ms = infer_action_chunk(policy, obs, flow_steps, cfg.chunk_size, device, use_amp_fp16=use_amp_fp16)
            infer_times.append(inf_ms)                # Log raw GPU chunk inference time
            buffer = list(chunk[:cfg.chunk_size])     # Refill local buffer with n=50 predicted actions
            traces.append({                           # Record OpenTelemetry-style execution span for observability
                "mode": label, "span": "vla_chunk_inference",
                "step": step_idx, "duration_ms": round(inf_ms, 2)
            })

        _ = buffer.pop(0)                             # Pop one 6-DoF action command for the robot actuators
        dt_ms = (time.perf_counter() - t_step) * 1000.0  # Measure total duration of this control tick
        step_times.append(dt_ms)                      # Record tick latency

    wall_sec = time.perf_counter() - t_ep_start       # Total wall-clock time for the 60-step episode
    peak_vram = (torch.cuda.max_memory_allocated() / (1024 ** 2)) if device == "cuda" else 0.0  # Peak VRAM in MB
    misses = sum(1 for t in step_times if t > slo_ms) # Count how many ticks violated the 50.0 ms deadline

    return RunMetrics(
        config_label=label,
        precision="amp_fp16" if use_amp_fp16 else "float32",
        flow_steps=flow_steps,
        execution_mode="Synchronous",
        peak_vram_mb=round(peak_vram, 1),
        infer_p50_ms=round(float(np.percentile(infer_times, 50)), 2),
        infer_p95_ms=round(float(np.percentile(infer_times, 95)), 2),
        infer_p99_ms=round(float(np.percentile(infer_times, 99)), 2),
        step_p50_ms=round(float(np.percentile(step_times, 50)), 2),
        step_p99_ms=round(float(np.percentile(step_times, 99)), 2),
        slo_budget_ms=round(slo_ms, 2),
        deadline_miss_pct=round((misses / cfg.episode_control_steps) * 100.0, 1),
        total_wall_sec=round(wall_sec, 3),
        effective_hz=round(cfg.episode_control_steps / wall_sec, 1),
    )


def run_asynchronous_benchmark(policy, cfg: BenchmarkConfig, dtype: torch.dtype, flow_steps: int, device: str, label: str, traces: list, use_amp_fp16: bool = False) -> RunMetrics:
    """SmolVLA Algorithm 1: Decoupled PolicyServer thread + RobotClient queue with early watermark trigger."""
    if device == "cuda":
        torch.cuda.empty_cache()                      # Clear unused cached VRAM before starting async benchmark
        torch.cuda.reset_peak_memory_stats()          # Reset peak VRAM counter

    obs = create_synthetic_observation(policy, dtype, device)  # Pre-allocate reusable observation tensors
    slo_ms = 1000.0 / cfg.control_freq_hz            # 50.0 ms real-time SLO budget per control tick
    watermark = int(cfg.chunk_size * cfg.async_trigger_threshold)  # 50 * 0.7 = 35 actions refill threshold

    # Pre-populate the action queue before starting the real-time episode loop
    init_chunk, first_ms = infer_action_chunk(policy, obs, flow_steps, cfg.chunk_size, device, use_amp_fp16=use_amp_fp16)
    action_queue: List[np.ndarray] = list(init_chunk[:cfg.chunk_size])  # Shared thread-safe action queue
    infer_times: List[float] = [first_ms]             # List tracking all GPU inference latencies

    lock = threading.Lock()                           # Mutex lock preventing race conditions on action_queue
    trigger_evt = threading.Event()                   # Event flag used by RobotClient to wake up PolicyServer
    stop_evt = threading.Event()                      # Event flag signaling PolicyServer to terminate cleanly
    state = {"inflight": False, "chunk_id": 1}        # Tracks active background GPU request and chunk counter

    def policy_worker():
        """Background worker thread simulating the decoupled PolicyServer running GPU inference asynchronously."""
        while not stop_evt.is_set():
            if trigger_evt.wait(timeout=0.005):       # Sleep until RobotClient triggers the low-queue watermark
                trigger_evt.clear()                   # Reset trigger event for the next cycle
                if stop_evt.is_set():
                    break                             # Exit immediately if episode ended
                # Run GPU forward pass concurrently while main thread continues popping queued actions
                chunk, inf_ms = infer_action_chunk(policy, obs, flow_steps, cfg.chunk_size, device, use_amp_fp16=use_amp_fp16)
                infer_times.append(inf_ms)            # Record background inference duration
                with lock:                            # Acquire mutex before mutating shared action_queue
                    action_queue.extend(list(chunk[:cfg.chunk_size]))  # Append fresh 50-step chunk
                    if len(action_queue) > cfg.chunk_size * 2:
                        del action_queue[:-cfg.chunk_size]  # Trim stale actions if queue exceeds 2x horizon
                    cid = state["chunk_id"]
                    state["chunk_id"] += 1            # Increment completed chunk ID
                    state["inflight"] = False         # Clear inflight flag so next watermark trigger can fire
                traces.append({                       # Log asynchronous inference span to trace list
                    "mode": label, "span": "async_policy_server_chunk",
                    "chunk_id": cid, "duration_ms": round(inf_ms, 2)
                })

    worker = threading.Thread(target=policy_worker, daemon=True)  # Instantiate daemon PolicyServer thread
    worker.start()                                    # Start background PolicyServer thread

    step_times: List[float] = []                      # Records per-tick latency on the foreground RobotClient
    t_ep_start = time.perf_counter()                  # Start episode wall-clock timer

    # Foreground RobotClient real-time actuation loop
    for step_idx in range(cfg.episode_control_steps):
        t_step = time.perf_counter()                  # Start single control-tick timer

        with lock:
            # Early trigger check (Alg. 1): if queue <= 35 actions and no GPU pass is running, request refill early
            if len(action_queue) <= watermark and not state["inflight"]:
                state["inflight"] = True              # Mark GPU request as active
                trigger_evt.set()                     # Signal background PolicyServer thread immediately

        # Pop next action immediately without blocking on GPU inference
        while True:
            with lock:
                if len(action_queue) > 0:
                    _ = action_queue.pop(0)           # Consume next 6-DoF action in sub-millisecond time
                    break
            time.sleep(0.0005)                        # Yield 0.5 ms only if queue ever reaches zero

        dt_ms = (time.perf_counter() - t_step) * 1000.0  # Measure foreground control-tick duration
        step_times.append(dt_ms)                      # Record tick latency

    stop_evt.set()                                    # Signal PolicyServer thread to shut down
    trigger_evt.set()                                 # Wake worker if currently waiting on trigger_evt
    worker.join(timeout=2.0)                          # Wait up to 2 seconds for background thread exit

    wall_sec = time.perf_counter() - t_ep_start       # Total episode elapsed wall-clock time
    peak_vram = (torch.cuda.max_memory_allocated() / (1024 ** 2)) if device == "cuda" else 0.0  # Peak VRAM in MB
    misses = sum(1 for t in step_times if t > slo_ms) # Count ticks exceeding the 50.0 ms real-time budget

    return RunMetrics(
        config_label=label,
        precision="amp_fp16" if use_amp_fp16 else "float32",
        flow_steps=flow_steps,
        execution_mode="Asynchronous",
        peak_vram_mb=round(peak_vram, 1),
        infer_p50_ms=round(float(np.percentile(infer_times, 50)), 2),
        infer_p95_ms=round(float(np.percentile(infer_times, 95)), 2),
        infer_p99_ms=round(float(np.percentile(infer_times, 99)), 2),
        step_p50_ms=round(float(np.percentile(step_times, 50)), 2),
        step_p99_ms=round(float(np.percentile(step_times, 99)), 2),
        slo_budget_ms=round(slo_ms, 2),
        deadline_miss_pct=round((misses / cfg.episode_control_steps) * 100.0, 1),
        total_wall_sec=round(wall_sec, 3),
        effective_hz=round(cfg.episode_control_steps / wall_sec, 1),
    )


def generate_plots(results: List[RunMetrics], out_dir: str):
    """Renders a 2-panel validation bar chart (p99 Latency & Peak VRAM) and saves it as a PNG."""
    labels = [r.config_label for r in results]         # Extract X-axis labels for all 4 benchmark runs
    p99_vals = [r.step_p99_ms for r in results]        # Extract p99 control-step latencies for Panel 1
    vram_vals = [r.peak_vram_mb for r in results]      # Extract peak VRAM footprints for Panel 2
    colors = ["#4A5568", "#3182CE", "#2B6CB0", "#2F855A"]  # Color palette distinguishing baseline vs optimized runs

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.5, 4.6), dpi=160)  # Create 1x2 side-by-side figure

    # Panel 1: Control Step p99 Tail Latency vs. 50 ms Real-Time Deadline
    b1 = ax1.bar(labels, p99_vals, color=colors[:len(results)], width=0.52)
    ax1.axhline(results[0].slo_budget_ms, color="#E53E3E", linestyle="--", lw=1.6, label="20 Hz Deadline (50 ms)")
    ax1.set_title("Control Step p99 Tail Latency (Lower is Better)", fontweight="bold")
    ax1.set_ylabel("Latency (ms)")
    ax1.tick_params(axis="x", rotation=14)
    ax1.legend()
    for bar in b1:
        # Annotate each bar with its exact millisecond value
        ax1.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 1.2, f"{bar.get_height():.1f} ms", ha="center", fontsize=8.5)

    # Panel 2: Peak GPU VRAM Footprint vs. GTX 1650 4096 MB Ceiling
    b2 = ax2.bar(labels, vram_vals, color=colors[:len(results)], width=0.52)
    ax2.axhline(4096, color="#DD6B20", linestyle="--", lw=1.6, label="GTX 1650 Limit (4096 MB)")
    ax2.set_title("Peak GPU VRAM Footprint", fontweight="bold")
    ax2.set_ylabel("Peak Allocated VRAM (MB)")
    ax2.set_ylim(0, 4600)
    ax2.tick_params(axis="x", rotation=14)
    ax2.legend()
    for bar in b2:
        # Annotate each bar with its exact VRAM usage in MB
        ax2.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 90, f"{bar.get_height():.0f} MB", ha="center", fontsize=8.5)

    plt.tight_layout()                                 # Adjust subplot spacing to prevent label clipping
    png_path = os.path.join(out_dir, "smolvla_validation_chart.png")
    plt.savefig(png_path)                              # Write chart image to disk
    print(f"[SAVE] Chart written to {png_path}")


def main():
    """Main entry point: executes all 4 benchmarks, prints the summary table, and exports telemetry artifacts."""
    cfg = BenchmarkConfig()                            # Instantiate default benchmark parameters
    os.makedirs(cfg.output_dir, exist_ok=True)         # Create output directory if it does not already exist
    hw = inspect_hardware()                            # Collect GPU/CUDA hardware specs
    device = hw["device"]                              # Target execution device ("cuda")

    print("=" * 80)
    print(f"SmolVLA Validation & Telemetry Harness | GPU: {hw['gpu_name']} ({hw['vram_total_mb']} MB)")
    print("=" * 80)

    results: List[RunMetrics] = []                     # Stores RunMetrics objects for all 4 configurations
    traces: List[Dict[str, Any]] = []                  # Stores span-level latency events across all runs

    # Load SmolVLA once in FP32 (fits within 4 GB VRAM and works seamlessly with AMP FP16 autocast)
    policy, _, _ = load_policy_and_processors(cfg.model_id, torch.float32, device)

    # Run 1: Synchronous Blocking Baseline in FP32 with K=10 flow steps
    results.append(run_synchronous_benchmark(policy, cfg, torch.float32, 10, device, "1. Sync FP32 (K=10)", traces, use_amp_fp16=False))

    # Run 2: Synchronous Blocking with AMP FP16 mixed precision (K=10 flow steps)
    results.append(run_synchronous_benchmark(policy, cfg, torch.float32, 10, device, "2. Sync AMP-FP16 (K=10)", traces, use_amp_fp16=True))

    # Run 3: Asynchronous Action-Chunked Execution (Algorithm 1) with AMP FP16 (K=10 flow steps)
    results.append(run_asynchronous_benchmark(policy, cfg, torch.float32, 10, device, "3. Async AMP-FP16 (K=10)", traces, use_amp_fp16=True))

    # Run 4: Asynchronous Action-Chunked Execution + Fast Flow-Matching (K=2 Euler steps)
    results.append(run_asynchronous_benchmark(policy, cfg, torch.float32, 2, device, "4. Async AMP-FP16 (K=2)", traces, use_amp_fp16=True))

    # Calculate relative wall-clock speedup for every run compared to Run 1 (Sync FP32)
    base_sec = results[0].total_wall_sec
    for r in results:
        r.speedup_vs_baseline = round(base_sec / max(r.total_wall_sec, 1e-6), 2)

    # Print formatted results table to the console
    print("\n" + "=" * 98)
    print(f"{'Configuration':<24} | {'VRAM (MB)':<10} | {'Infer p50':<10} | {'Step p99':<10} | {'Miss %':<7} | {'Wall (s)':<8} | {'Speedup':<7}")
    print("-" * 98)
    for r in results:
        print(
            f"{r.config_label:<24} | {r.peak_vram_mb:<10.1f} | {r.infer_p50_ms:<8.1f}ms | "
            f"{r.step_p99_ms:<8.2f}ms | {r.deadline_miss_pct:<6.1f}% | "
            f"{r.total_wall_sec:<7.3f}s | {r.speedup_vs_baseline:<6.2f}x"
        )
    print("=" * 98)

    # Save structured JSON telemetry report (hardware + config + all run metrics)
    with open(os.path.join(cfg.output_dir, "smolvla_telemetry_report.json"), "w") as f:
        json.dump({"hardware": hw, "config": asdict(cfg), "metrics": [asdict(r) for r in results]}, f, indent=2)

    # Save span-level execution traces
    with open(os.path.join(cfg.output_dir, "trace_spans.json"), "w") as f:
        json.dump(traces, f, indent=2)

    # Render and save the 2-panel PNG validation chart
    generate_plots(results, cfg.output_dir)
    print(f"[DONE] All telemetry artifacts saved inside '{cfg.output_dir}/'")


if __name__ == "__main__":
    main()                                             # Execute main() when run directly from the command line